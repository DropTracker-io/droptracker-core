"""SOTW/BOTW messages (suggestion #312): the defaults a new race starts with,
the standings table, the "How to score" list and the new-leader post."""
import importlib.util
import json
import os
import sys
from types import SimpleNamespace

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


comp = _load("_comp_msg_ut", "services/competition.py")
notes = _load("_en_msg_ut", "services/event_notifications.py")
layouts = _load("_eml_msg_ut", "services/event_message_layouts.py")
engine = _load("_engine_msg_ut", "services/event_engine.py")
board = _load("_board_msg_ut", "services/event_board.py")

BOTW = {"kind": "competition", "metric_kind": "boss", "npcs": ["Zulrah"],
        "ranking": {"mode": "points", "gained_per_point": 1}}


class TestDefaults:
    def test_new_race(self):
        cfg = notes.effective_message_config(notes.competition_default_message_config())
        t = cfg["toggles"]
        assert t["event_started"] and t["event_ended"] and t["event_lead_change"]
        assert not t["event_lead_change_in_game"] and not t["event_competition_bonus"]
        assert not t["event_starting_soon"] and not t["event_ending_soon"]
        assert t["event_pending"] and t["event_activation_failed"] and t["event_end_failed"]
        assert cfg["leaderboard"]["style"] == "table"
        assert cfg["leaderboard"]["board_image"] is False

    def test_other_events_are_unchanged(self):
        cfg = notes.effective_message_config(None)
        assert cfg["leaderboard"]["style"] == "picture"
        assert cfg["toggles"]["event_starting_soon"] is True

    @pytest.mark.parametrize("on", [True, False])
    def test_an_old_config_drives_both_with_one_switch(self, on):
        cfg = notes.effective_message_config({"toggles": {"event_lead_change": on}})
        assert cfg["toggles"]["event_lead_change_in_game"] is on

    def test_only_a_config_with_both_switches_announces_solo_leaders(self):
        assert not notes.solo_lead_posts(None)
        assert not notes.solo_lead_posts(json.dumps({"toggles": {"event_lead_change": True}}))
        assert notes.solo_lead_posts(json.dumps(notes.competition_default_message_config()))
        assert not notes.solo_lead_posts({"toggles": {
            "event_lead_change": False, "event_lead_change_in_game": False}})


class TestTable:
    def _rows(self):
        cfg = comp.CompetitionConfig(BOTW)
        data = [("its ozzy", 398, 0), ("Twelve Chars", 1200, 50), ("A", 7, 0)]
        return [{"name": n, "score": k + b,
                 "table": comp.standings_table(
                     {"gained": k, "bonus_points": b, "points": k + b}, cfg)}
                for n, k, b in data]

    def test_columns_line_up_and_fit_a_phone(self):
        text = layouts.standings_lines(self._rows(), 10)
        lines = text.strip("`").strip("\n").split("\n")
        assert lines[0].split() == ["#", "Player", "KC", "Bonus", "Pts"]
        assert lines[2].split() == ["2", "Twelve", "Chars", "1,200", "50", "1,250"]
        assert len({len(line) for line in lines}) == 1
        assert max(len(line) for line in lines) <= 36

    def test_team_names_cannot_break_out_of_the_block(self):
        row = self._rows()[0]
        row["name"] = "```\n@everyone with a long name"
        assert layouts.standings_lines([row], 5).count("```") == 2

    def test_picture_style_keeps_the_medal_list(self):
        rows = board.styled_standings(self._rows(), {"leaderboard": {"style": "picture"}})
        assert layouts.standings_lines(rows, 3).startswith("\U0001F947")
        assert "```" in layouts.standings_lines(
            board.styled_standings(self._rows(), {"leaderboard": {"style": "table"}}), 3)

    def test_a_race_on_kills_has_no_points_columns(self):
        cfg = comp.CompetitionConfig({**BOTW, "ranking": {"mode": "gained"}})
        assert comp.standings_table({"gained": 5}, cfg)["headers"] == ["KC"]


class TestScoringLines:
    def test_kills_and_a_bonus(self):
        cfg = comp.CompetitionConfig({**BOTW, "bonus_rules": [
            {"id": 1, "type": "pet", "points": 50, "max_awards": 1, "pets": ["Pet snakeling"]}]})
        assert comp.scoring_lines(cfg) == ["1 point per kill", "Pet Snakeling: +50 points (once)"]

    def test_ranked_by_kills_needs_no_list(self):
        assert comp.scoring_lines(
            comp.CompetitionConfig({**BOTW, "ranking": {"mode": "gained"}})) == []

    def test_the_list_rides_in_the_metric_line(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "services.event_notifications", notes)
        ctx = layouts.notification_context("event_started", {
            "event_id": 1, "competition_metric_line": "**Boss** Zulrah",
            "scoring_lines": ["1 point per kill"], "team_count": None})
        assert "**How to score**\n• 1 point per kill" in ctx["competition_metric_line"]
        assert "team_count" not in ctx


class _Redis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True


class TestSoloLead:
    @pytest.fixture
    def redis(self, monkeypatch):
        r = _Redis()
        monkeypatch.setitem(sys.modules, "utils.redis",
                            SimpleNamespace(redis_client=SimpleNamespace(client=r)))
        return r

    def _leader(self, monkeypatch, scores):
        monkeypatch.setitem(sys.modules, "services.competition", comp)
        return engine._solo_leader({p: {"gained": g, "bonus_points": 0}
                                    for p, g in scores.items()}, comp.CompetitionConfig(BOTW))

    def test_a_tie_or_no_score_has_no_leader(self, monkeypatch):
        assert self._leader(monkeypatch, {1: 5, 2: 5}) is None
        assert self._leader(monkeypatch, {1: 0}) is None
        lead = self._leader(monkeypatch, {1: 5, 2: 9})
        assert (lead["player_id"], lead["runner_up_id"], lead["runner_up_value"]) == (2, 1, 5)

    def test_first_leader_is_silent_then_one_post_per_cooldown(self, redis):
        claim = engine._claim_solo_lead
        assert not claim(7, 1, None)          # first ever leader: recorded only
        assert claim(7, 2, 1)                 # overtaken: posted
        assert not claim(7, 1, 2)             # straight back: inside the cooldown
        assert not claim(7, 1, 1)             # still inside it
        redis.data.pop(engine.SOLO_LEAD_COOLDOWN_KEY.format(event_id=7))
        assert claim(7, 1, 1)                 # still leading afterwards: posted once
        assert not claim(7, 1, 1)

    def test_no_redis_means_no_post(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "utils.redis",
                            SimpleNamespace(redis_client=SimpleNamespace(client=None)))
        assert not engine._claim_solo_lead(7, 2, 1)

    @pytest.mark.parametrize("kind,wanted", [("botw", False), ("bingo", True)])
    def test_races_use_the_in_game_switch(self, monkeypatch, kind, wanted):
        monkeypatch.setitem(sys.modules, "services.event_notifications", notes)
        cfg = json.dumps({"toggles": {"event_lead_change": True,
                                      "event_lead_change_in_game": False}})
        assert engine._event_broadcast_in_game_wanted(
            {"kind": kind, "message_config": cfg}, "event_lead_change") is wanted
