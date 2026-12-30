"""The event banner on the start post, "players" in the pot line, and the stored
"New leader" default (suggestion #312)."""
import importlib.util
import json
import os
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


prizes = _load("_prizes_banner_ut", "services/event_prizes.py")
layouts = _load("_layouts_banner_ut", "services/event_message_layouts.py")
migration = _load("_web199a_ut", "alembic/versions/web199a_lead_change_layout.py")


class TestPotLine:
    def test_players_share_the_pot_when_nobody_is_on_a_team(self):
        assert prizes.pot_line("170M", "custom_split", 3, individual=True).endswith(
            "split among the top players")
        assert prizes.pot_line("170M", "top_n", 3, individual=True).endswith("top 3 players split it")

    def test_team_events_read_as_before(self):
        assert prizes.pot_line("170M", "custom_split", 3).endswith("split among the top teams")
        assert prizes.pot_line("170M", "top_n", 3).endswith("top 3 teams split it")

    @pytest.mark.parametrize("kind,formation,expected", [
        ("standard", "solo", True), ("bingo", "self_join", False), ("standard", None, False)])
    def test_who_competes_outside_races(self, kind, formation, expected):
        ev = SimpleNamespace(id=1, kind=kind, formation_mode=formation)
        assert prizes.players_compete(None, ev) is expected

    @pytest.mark.parametrize("fmt,expected", [("individual", True), ("teams", False)])
    def test_who_competes_in_a_race(self, monkeypatch, fmt, expected):
        import sys

        comp = _load("_comp_banner_ut", "services/competition.py")
        task = SimpleNamespace(config=json.dumps({
            "kind": "competition", "metric_kind": "boss", "npcs": ["Zulrah"], "format": fmt}))
        monkeypatch.setitem(sys.modules, "services.competition", comp)
        monkeypatch.setitem(sys.modules, "services.competition_setup",
                            SimpleNamespace(competition_task=lambda s, i: task))
        ev = SimpleNamespace(id=1, kind="botw", formation_mode="admin_assign")
        assert prizes.players_compete(None, ev) is expected


    @pytest.mark.parametrize("formation,expected", [("solo", 3), ("self_join", 1)])
    def test_top_three_is_not_cut_to_the_number_of_teams_when_players_win(self, formation, expected):
        ev = SimpleNamespace(id=1, kind="standard", formation_mode=formation, buyins_enabled=False,
                             prize_config='{"distribution": "top_n", "top_n": 3}')
        assert prizes.pot_summary(None, ev, team_count=1)["top_n"] == expected


class TestBanner:
    """The suite stubs the Discord library, so stand-ins record what is built."""

    SPEC = {"accent_color": None, "blocks": [{"type": "text", "content": "started"}]}

    @pytest.fixture(autouse=True)
    def _library(self, monkeypatch):
        import sys

        def text(content):
            return ("text", content)

        fake = SimpleNamespace(
            ContainerComponent=lambda *kids, **kw: list(kids),
            MediaGalleryComponent=lambda items: ("media", items[0]),
            MediaGalleryItem=lambda media: media,
            TextDisplayComponent=text,
            SectionComponent=None, SeparatorComponent=None, ThumbnailComponent=None,
            UnfurledMediaItem=None)
        monkeypatch.setitem(sys.modules, "interactions",
                            SimpleNamespace(ActionRow=None, Button=None, ButtonStyle=None,
                                            models=fake))
        monkeypatch.setitem(sys.modules, "interactions.models", fake)

    def test_banner_is_above_the_text_and_below_the_ping(self):
        kids = layouts.build_components(self.SPEC, ping_text="<@&1>",
                                        banner_ref="attachment://b.jpg",
                                        image_ref="attachment://board.png")[0]
        assert kids == [("text", "<@&1>"), ("media", "attachment://b.jpg"),
                        ("text", "started"), ("media", "attachment://board.png")]

    def test_no_banner_changes_nothing(self):
        assert layouts.build_components(self.SPEC)[0] == [("text", "started")]


class TestLeadChangeMigration:
    def _bind(self, blocks, group_id=1):
        conn = sa.create_engine("sqlite://").connect()
        conn.execute(sa.text("CREATE TABLE web_event_message_layouts "
                             "(group_id INT, event_id INT, message_type TEXT, layout TEXT)"))
        conn.execute(sa.text("INSERT INTO web_event_message_layouts VALUES "
                             "(:g, 0, 'event_lead_change', :l)"),
                     {"g": group_id, "l": json.dumps({"blocks": blocks})})
        return conn

    def _blocks(self, conn):
        return json.loads(conn.execute(sa.text(
            "SELECT layout FROM web_event_message_layouts")).scalar())["blocks"]

    def test_new_layout_is_the_code_default(self):
        assert migration.NEW == layouts.DEFAULT_LAYOUTS["event_lead_change"]["blocks"]

    def test_old_default_is_updated_and_can_go_back(self):
        conn = self._bind(migration.OLD)
        migration.swap(conn, migration.OLD, migration.NEW)
        assert self._blocks(conn) == migration.NEW
        migration.swap(conn, migration.NEW, migration.OLD)
        assert self._blocks(conn) == migration.OLD

    @pytest.mark.parametrize("blocks,group", [
        ([{"type": "text", "content": "ours"}], 1), (migration.OLD, 407)])
    def test_edited_and_group_layouts_are_left_alone(self, blocks, group):
        conn = self._bind(blocks, group)
        migration.swap(conn, migration.OLD, migration.NEW)
        assert self._blocks(conn) == blocks
