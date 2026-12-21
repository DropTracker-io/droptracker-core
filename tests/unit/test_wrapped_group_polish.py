"""Clan Wrapped polish (2026-12-21): pages agree, small awards hide, personas vary,
and a coin stack never reaches the biggest-drops read."""
from datetime import datetime
from unittest.mock import MagicMock

import importlib.util
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_recap = _load("_recap_for_polish_test", "services/recap.py")
_wrapped = _load("_wrapped_for_polish_test", "services/wrapped.py")
_services = sys.modules["services"]
_saved = {k: getattr(_services, k, None) for k in ("recap", "wrapped")}
_services.recap, _services.wrapped = _recap, _wrapped
try:
    wg = _load("_wrapped_group_polish_under_test", "services/wrapped_group.py")
finally:
    for k, v in _saved.items():
        setattr(_services, k, v)


def _facts(**over):
    f = {"clan": {"members_active": 100}, "loot": {}, "achievements": {}, "awards": [],
         "deaths": {}, "pets": {}, "clan_log": {}, "skills": {}, "events": [], "habits": {}}
    f.update(over)
    return f


class TestDeathsAgree:
    def test_award_and_grid_take_the_deaths_page_figures(self):
        f = _facts(
            deaths={"total": 33240, "planker": {"name": "Dudeman IM", "deaths": 1479}},
            achievements={"deaths": 35303, "pbs": 5},
            awards=[{"key": "deaths", "label": "Most deaths", "player_id": 1,
                     "name": "Someone", "value": 553}],
        )
        wg._agree_with_deaths_page(f)
        assert f["achievements"]["deaths"] == 33240
        assert f["awards"][0]["name"] == "Dudeman IM"
        assert f["awards"][0]["value"] == 1479

    def test_no_planker_leaves_everything(self):
        f = _facts(achievements={"deaths": 7},
                   awards=[{"key": "deaths", "name": "A", "value": 30}])
        wg._agree_with_deaths_page(f)
        assert f["achievements"]["deaths"] == 7
        assert f["awards"][0]["name"] == "A"


class TestAwardMinimums:
    def test_trivial_awards_are_left_out(self):
        months = [("2026-01", {"standouts": {"categories": [
            {"key": "pvp_kills", "label": "Most PvP kills", "entries": [{"player_id": 1, "value": 1}]},
            {"key": "pbs", "label": "Most personal bests", "entries": [{"player_id": 2, "value": 40}]},
        ]}})]
        out = wg._fold_awards(months, {1: "a", 2: "b"})
        assert [a["key"] for a in out] == ["pbs"]


class TestPersonaAcrossClans:
    def _clan(self, clog, deaths, raid=0.0):
        return {"facts": _facts(clan_log={"count": clog}, deaths={"total": deaths},
                                loot={"raid_share": raid, "total": 1})}

    def test_clans_get_the_trait_they_lead_in(self):
        payloads = {i: self._clan(400 + i, 4000) for i in range(12)}
        payloads[100] = self._clan(300, 40000)            # fewer slots, far more deaths
        payloads[101] = self._clan(300, 4000, raid=0.9)   # the raiders
        wg.apply_ranks(payloads)
        assert payloads[100]["facts"]["persona"]["key"] == "daredevils"
        assert payloads[101]["facts"]["persona"]["key"] == "raid_clan"
        assert payloads[11]["facts"]["persona"]["key"] == "collectors"

    def test_middling_clan_is_the_fellowship(self):
        payloads = {i: self._clan(100 + i * 50, 4000 + i * 1000) for i in range(12)}
        wg.apply_ranks(payloads)
        assert payloads[0]["facts"]["persona"]["key"] == "fellowship"

    def test_few_stories_keep_their_own_pick(self):
        payloads = {1: self._clan(400, 4000)}
        payloads[1]["facts"]["persona"] = {"key": "collectors"}
        wg.apply_ranks(payloads)
        assert payloads[1]["facts"]["persona"]["key"] == "collectors"


class TestBiggestDropCandidates:
    def test_thin_months_and_coins_never_reach_the_query(self, monkeypatch):
        seen = {}

        def fake_rows(session, sql, params, expanding=()):
            seen["items"] = params["items"]
            return []

        monkeypatch.setattr(wg, "_rows", fake_rows)
        monkeypatch.setattr(wg.pw, "year_bounds", lambda y, t: (datetime(2026, 1, 1), datetime(2027, 1, 1)))
        months = [
            ("2026-06", {"biggest_drop": {"item_id": 995, "value": 1}, "top_items": [
                {"item_id": 995, "loot": 6253, "drops": 2}]}),
            ("2026-03", {"biggest_drop": {"item_id": 5316, "value": 99223}}),
            ("2026-10", {"biggest_drop": {"item_id": 34717, "value": 3_816_000_000}}),
            ("2026-11", {"top_items": [{"item_id": 995, "loot": 900_000_000, "drops": 3}]}),
        ]
        wg._biggest_drops(MagicMock(), [1, 2], months, 2026, None, {})
        assert seen["items"] == [34717]


class TestGlobalStoryIsNotAClan:
    def test_global_story_is_left_out_of_rank_and_persona(self):
        payloads = {i: {"facts": _facts(clan_log={"count": 400 + i}, deaths={"total": 4000},
                                        loot={"total": 10 + i})} for i in range(3, 15)}
        payloads[2] = {"facts": {**_facts(loot={"total": 10**15}), "global": True}}
        wg.apply_ranks(payloads)
        assert "rank" not in payloads[2]["facts"] or payloads[2]["facts"].get("rank") is None
        assert payloads[14]["facts"]["rank"]["position"] == 1
        assert payloads[14]["facts"]["rank"]["of"] == 12
