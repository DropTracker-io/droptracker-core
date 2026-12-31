"""The message editor's preview speaks for the event being edited (suggestion
#312): a points race must not preview as "Zulrah — most kills gained wins"."""
import importlib.util
import json
import os
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def real(monkeypatch):
    """The real modules the preview reads, in place of the stubbed package."""
    mods = {}
    for name in ("competition", "event_notifications", "event_message_layouts",
                 "event_prizes", "event_board", "event_lifecycle"):
        mods[name] = _load(f"_preview_ut_{name}", f"services/{name}.py")
        monkeypatch.setitem(sys.modules, f"services.{name}", mods[name])
        monkeypatch.setattr(sys.modules["services"], name, mods[name], raising=False)
    monkeypatch.setitem(sys.modules, "services.event_signup", SimpleNamespace(
        signup_close_at=lambda ev: ev.starts_at))
    monkeypatch.setitem(sys.modules, "services.event_lightning", SimpleNamespace(
        compose=lambda data, loc: {"headline": None, "detail": None}))
    monkeypatch.setitem(sys.modules, "services.event_point_awards", SimpleNamespace(
        scope_group_ids=lambda s, ev: [], load_config_row=None,
        effective_points_config=None, pays_anything=None))
    return SimpleNamespace(**mods, preview=_load("_preview_ut", "services/event_message_preview.py"))


def _race(**over):
    return {"kind": "competition", "metric_kind": "boss", "npcs": ["Sarachnis"],
            "format": "individual", "ranking": {"mode": "points", "gained_per_point": 1},
            "bonus_rules": [{"id": 1, "type": "pet", "points": 30, "max_awards": 1,
                             "pets": ["Sraracha"]}], **over}


def _event(**over):
    base = dict(id=326, group_id=126, name="Spider week", kind="botw", status="draft",
                description="Bring a cudgel", starts_at=datetime(2027, 1, 3, 22),
                ends_at=datetime(2027, 1, 10, 22), message_config=None, schedule_config=None,
                buyins_enabled=False, prize_config=None, formation_mode="admin_assign",
                mode="standard", banner_url=None, partial_points=False,
                has_bingo=False)
    return SimpleNamespace(**{**base, **over})


@pytest.fixture
def build(real, monkeypatch):
    def run(event, config=None):
        task = SimpleNamespace(config=json.dumps(config)) if config else None
        monkeypatch.setitem(sys.modules, "services.competition_setup",
                            SimpleNamespace(competition_task=lambda s, i: task))
        monkeypatch.setattr(real.event_lifecycle, "competition_standings", lambda s, e: {
            "config": None, "players": [], "teams": [], "team": None}, raising=False)
        session = MagicMock()
        query = session.query.return_value.filter.return_value
        query.count.return_value = 1
        query.order_by.return_value.limit.return_value = [("Reds",), ("Blues",)]
        query.order_by.return_value.first.return_value = ("Get a fang",)
        return real.preview.message_preview(session, event)
    return run


class TestStartMessage:
    def test_a_points_race_says_points_and_names_its_own_boss(self, build):
        got = build(_event(), _race())["types"]["event_started"]
        line = got["values"]["competition_metric_line"]
        assert line.startswith("**Boss** Sarachnis — most points wins")
        assert "**How to score**\n• 1 point per kill" in line and "Sraracha" in line
        assert "Zulrah" not in json.dumps(got) and got["example"] == []

    def test_a_kills_race_still_says_kills(self, build):
        line = build(_event(), _race(ranking={"mode": "gained"}))["types"]["event_started"][
            "values"]["competition_metric_line"]
        assert line.startswith("**Boss** Sarachnis — most kills gained wins")

    def test_lines_the_event_does_not_use_are_none(self, build):
        values = build(_event(description=None), _race())["types"]["event_started"]["values"]
        assert values["description"] is None
        assert values["pot_started_line"] is None and values["schedule_line"] is None
        assert values["team_count"] is None  # one hidden roster team on a solo race

    def test_the_preview_and_the_sent_message_share_one_payload(self, real, build, monkeypatch):
        monkeypatch.setattr(real.event_lifecycle, "started_extra",
                            lambda s, e, n: {"description": "from the sender"})
        assert build(_event(), _race())["types"]["event_started"]["values"][
            "description"] == "from the sender"


class TestStandIns:
    def test_only_what_is_not_known_yet_is_marked(self, build):
        lead = build(_event(), _race())["types"]["event_lead_change"]
        assert lead["values"]["lead_via_line"] == "412 points, 14 ahead of Durial321"
        assert set(lead["example"]) == {"team_name", "lead_via_line"}
        assert lead["values"]["event_name"] == "Spider week"
        assert lead["values"]["task_label"] is None  # a solo race names no task

    def test_other_events_name_one_of_their_own_tasks(self, build):
        lead = build(_event(kind="bingo"))["types"]["event_lead_change"]
        assert lead["values"]["task_label"] == "Get a fang"
        assert "task_label" in lead["example"]

    def test_bonus_example_is_a_bonus_this_race_has(self, build):
        got = build(_event(), _race())["types"]["event_competition_bonus"]
        assert got["values"]["points"] == "30"
        assert "Sraracha" in got["values"]["bonus_reason_line"]
        assert "bonus_reason_line" in got["example"]

    def test_draft_standings_use_the_race_unit_and_are_marked(self, build):
        board = build(_event(), _race(metric_kind="skill", skill="mining", npcs=[],
                                      bonus_rules=[], ranking={"mode": "gained"}))
        standings = board["types"]["event_ending_soon"]["standings"]
        assert "2.48M XP" in standings["text"] and standings["example"] is True

    def test_team_events_use_their_real_team_names(self, build):
        got = build(_event(kind="bingo"))["types"]["event_ended"]
        assert "**Reds**" in got["standings"]["text"]
        assert got["values"]["competition_metric_line"] is None

    def test_loot_value_kinds_show_gp(self, real):
        rows = real.preview.example_standings(None, [], gp=True)
        assert rows[0]["score_text"].endswith("GP")


def test_types_the_event_does_not_settle_keep_the_generic_examples(build):
    got = build(_event(kind="bingo"))["types"]["event_completion"]
    assert got["values"]["event_name"] == "Spider week"
    assert "task_label" not in got["values"] and "player_name" not in got["values"]


def test_banner_and_footer_come_from_the_event(build):
    got = build(_event(banner_url="https://x.test/b.png"), _race())
    assert got["banner_url"] == "https://x.test/b.png"
    assert got["footer"].startswith("-# Spider week")


def test_every_placeholder_reported_exists_in_the_editor(real, build):
    for kind, entry in build(_event(), _race())["types"].items():
        known = {*real.event_message_layouts._COMMON_TOKENS,
                 *real.event_message_layouts.TYPE_META[kind]["tokens"]}
        assert set(entry["values"]) <= known, kind
        assert set(entry["example"]) <= set(entry["values"]), kind
